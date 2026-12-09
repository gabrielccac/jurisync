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
SECRETS = (AUTHOR, "Fulana", AUTHOR_CPF, "123.456.789-09", LAWYER, LAWYER_CPF, "Laudo", "Procura", INSS[0], MP[0])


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
    assert_no_personal_data(caplog, status, store.audit(spec.tenant, status.job_id))
    runner.shutdown()


# -- helpers for the scenarios -------------------------------------------------------------------------------------


class Context:
    """A PreparationContext in memory, for calling the adapter without the runner."""

    def __init__(self, remote=None, done=None):
        self.remote, self.done, self.events, self.items = remote, dict(done or {}), [], {}

    job_id = "job-test"

    @property
    def remote_draft_id(self):
        return self.remote

    def completed(self, phase):
        return self.done.get(phase)

    def reserve_remote_creation(self):
        self.events.append(("reserve",))

    def bind_remote_draft(self, remote):
        self.remote = remote
        self.events.append(("bind", remote))

    def record_phase_done(self, phase, fingerprint):
        self.done[phase] = fingerprint

    def emit_event(self, phase, code, **details):
        self.events.append((phase, code, details.get("item_ref"), details.get("status", "ok")))

    def update_items(self, kind, **counts):
        self.items[kind] = counts

    def heartbeat(self):
        pass


def assert_no_personal_data(caplog, *texts):
    """Nothing a test used as a name, CPF, file name or draft link reaches the logs or the status."""
    blob = caplog.text + "".join(str(text) for text in texts)
    for secret in SECRETS:
        assert secret not in blob, secret
    assert "idProcesso" not in blob and "update.seam" not in blob
    assert "900" not in caplog.text  # the draft's number is in the status, never in the log


def bound_transport(server, artifacts, draft_id):
    adapter = adapter_for(server, artifacts)
    context = adapter.transport()
    transport = context.__enter__()
    transport.bind(draft_id)
    return adapter, transport


def ready_draft(server, artifacts, store, spec=None):
    spec = spec or make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.state == "ready", status.issue
    runner.shutdown()
    return spec, status.remote_draft_id


# -- transport -----------------------------------------------------------------------------------------------------


def test_the_fake_portal_refuses_an_old_viewstate_and_the_transport_always_sends_the_last(server):
    from jurisync.connectors.pje.filing import PjeTransport

    transport = PjeTransport(TRF5, server.session(), sleep=lambda seconds: None)
    transport.get(transport.register_url)
    old = transport.state
    fields = {"processoTrfForm": "processoTrfForm"}
    transport.ajax(transport.register_url, fields, "_viewRoot", {"act:r_combo:x": "act:r_combo:x"}, read=True)
    assert transport.state != old and server.stale == 0
    transport.state = old
    with pytest.raises(RuntimeError, match="HTTP 500"):
        transport.ajax(transport.register_url, fields, "_viewRoot", {"act:r_combo:x": "act:r_combo:x"}, read=True)
    assert server.stale == 1


def test_a_verification_cannot_write_and_a_write_needs_the_bound_draft_open(server, artifacts):
    from jurisync.connectors.pje.filing.transport import DraftMismatch, ReadOnlyViolation

    draft = server.new_draft()
    adapter, transport = bound_transport(server, artifacts, draft.id)
    transport.open_draft(transport.draft_ref(f"{transport.update_url}?idProcesso={draft.id}", draft.id))
    transport.read_only = True
    with pytest.raises(ReadOnlyViolation):
        transport.ajax(transport.update_url, {}, "_viewRoot", {"act:w_char_save": "act:w_char_save"}, read=False)
    transport.read_only = False
    transport.bind("123")
    with pytest.raises(DraftMismatch):
        transport.ajax(transport.update_url, {}, "_viewRoot", {"act:w_char_save": "act:w_char_save"}, read=False)
    with pytest.raises(DraftMismatch):
        transport.draft_ref(f"https://outro.example.invalid/pje/Processo/update.seam?idProcesso={draft.id}", draft.id)
    with pytest.raises(DraftMismatch):
        transport.draft_ref(f"{transport.update_url}?idProcesso=1", draft.id)
    assert server.writes() == []


# -- creation ------------------------------------------------------------------------------------------------------


def test_a_lost_answer_to_incluir_leaves_the_creation_ambiguous_and_never_creates_twice(
    server, artifacts, store, caplog
):
    server.fault("act:w_incluir", "lose_after")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.state == "creation_ambiguous"
    assert status.issue.code == "filing_creation_ambiguous"
    assert status.next_action.action == "reconcile_portal"
    from jurisync.core.errors import InputError

    with pytest.raises(InputError):
        runner.start_or_resume(spec.tenant, status.job_id)
    assert server.created == 1
    assert_no_personal_data(caplog, status)
    runner.shutdown()


def test_a_draft_url_on_another_host_after_incluir_is_never_bound(server, artifacts, store, monkeypatch):
    from types import SimpleNamespace

    from tests.connectors.pje import pje_draft_fake

    def elsewhere(self, url, fields, files, action):
        draft = self.server.new_draft()
        body = (
            '<meta name="Ajax-Response" content="redirect"/>'
            f'<meta name="Location" content="https://outro.example.invalid/pje/Processo/update.seam?idProcesso={draft.id}"/>'
        )
        return self._reply(url, body, state=False)

    monkeypatch.setattr(pje_draft_fake.FakeSession, "w_incluir", elsewhere)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert (status.state, status.remote_draft_id) == ("creation_ambiguous", None)
    assert SimpleNamespace(created=server.created).created == 1
    runner.shutdown()


def test_a_failure_right_after_the_bind_resumes_the_same_draft(server, artifacts, store, caplog):
    server.fault("act:r_subject_search", "drop_before")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    assert (failed.issue.code, failed.issue.retryable) == ("portal_unavailable", True)
    assert failed.progress.completed_phases == ("create_draft",)
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready" and status.remote_draft_id == failed.remote_draft_id
    assert server.created == 1 and server.stale == 0
    assert_no_personal_data(caplog, failed, status)
    runner.shutdown()


def test_a_session_that_expires_mid_phase_stops_resumably_and_the_resume_finishes(server, artifacts, store, caplog):
    server.fault("act:w_body_insert", "expire")
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    assert (failed.issue.code, failed.issue.retryable) == ("portal_unavailable", True)
    assert failed.progress.completed_phases == ("create_draft", "subjects")
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    draft = server.drafts[status.remote_draft_id]
    assert len(draft.passive) == 1 and len(draft.others) == 1 and len(draft.active) == 2
    assert server.created == 1
    assert_no_personal_data(caplog, failed, status)
    runner.shutdown()


def test_a_login_that_does_not_go_through_keeps_its_reason(server, artifacts, store):
    from jurisync.core.session_pool import LoginFailed

    def refused(portal):
        raise LoginFailed("refused", reason="otp_refused")

    adapter = PjeFilingAdapter(TRF5, refused, StoredArtifacts(artifacts))
    runner = runner_for(store, adapter)
    status = run_to_end(runner, make_spec(artifacts))
    assert (status.state, status.issue.code, status.issue.owner) == ("preparing_failed", "otp_refused", "support")
    assert server.requests == []
    runner.shutdown()


# -- identity in the grids -----------------------------------------------------------------------------------------


def test_a_homonym_with_another_cpf_is_not_the_author(server, artifacts):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Author

    draft = server.new_draft()
    server.people[HOMONYM_CPF] = Person(AUTHOR, HOMONYM_CPF)
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": HOMONYM_CPF, "address": None})
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(f"{transport.update_url}?idProcesso={draft.id}", draft.id)
    result = AuthorStep(transport, PartiesStep(transport)).ensure(ref, Author(AUTHOR, AUTHOR_CPF))
    assert result["added"] is True
    assert [party["cpf"] for party in draft.active] == [HOMONYM_CPF, AUTHOR_CPF]


def test_an_address_with_the_right_cep_and_another_number_is_not_reused(server, artifacts):
    from jurisync.connectors.pje.filing.author import AuthorStep
    from jurisync.connectors.pje.filing.parties import PartiesStep
    from jurisync.connectors.pje.filing.plan import Address, Author

    draft = server.new_draft()
    server.people[AUTHOR_CPF].addresses.append({"cep": "50000-000", "numero": "99"})
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": 0})
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(f"{transport.update_url}?idProcesso={draft.id}", draft.id)
    step = AuthorStep(transport, PartiesStep(transport))
    author = Author(AUTHOR, AUTHOR_CPF, Address("50000-000", "10"))
    assert step.address_selected(ref, author) is False
    assert step.ensure(ref, author) == {"added": False, "addressChanged": True}
    assert server.people[AUTHOR_CPF].addresses == [
        {"cep": "50000-000", "numero": "99"},
        {"cep": "50000-000", "numero": "10"},
    ]
    assert draft.active[0]["address"] == 1
    assert step.address_selected(ref, author) is True


def test_a_priority_shown_only_in_the_selector_is_still_added(server, artifacts):
    from jurisync.connectors.pje.filing.characteristics import CharacteristicsStep
    from jurisync.connectors.pje.filing.plan import Characteristics

    draft = server.new_draft()
    draft.legal_aid, draft.claim = "true", "5.000,00"
    _, transport = bound_transport(server, artifacts, draft.id)
    ref = transport.draft_ref(f"{transport.update_url}?idProcesso={draft.id}", draft.id)
    wanted = Characteristics("5.000,00", True, False, ("Idoso(a)",))
    step = CharacteristicsStep(transport)
    assert step.read(ref).matches(wanted) is False  # "Idoso(a)" is an option of the selector, not a saved priority
    assert step.ensure(ref, wanted) == {"fieldsSaved": False, "priorityAdded": True}
    assert draft.priorities == ["Idoso(a)"]
    assert step.ensure(ref, wanted) == {"fieldsSaved": False, "priorityAdded": False}


# -- Não Protocolados ----------------------------------------------------------------------------------------------


def drafts_of_the_author(server, count):
    drafts = []
    for _ in range(count):
        draft = server.new_draft()
        draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF, "address": None})
        draft.passive.append({"name": INSS[0], "cnpj": INSS[1]})
        drafts.append(draft)
    return drafts


def test_a_draft_on_the_second_page_is_found_and_deleted_after_reading_every_page(server, artifacts):
    from jurisync.connectors.pje.filing.pending import PendingStep

    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 5)
    _, transport = bound_transport(server, artifacts, None)
    step = PendingStep(transport)
    found = step.search(cpf=AUTHOR_CPF)
    assert found.complete and [row.draft_id for row in found.rows] == [draft.id for draft in drafts]
    assert step.find(drafts[3].id, cpf=AUTHOR_CPF, name=AUTHOR) is not None
    adapter = adapter_for(server, artifacts)
    adapter.delete(drafts[3].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[3].id]
    assert sum(action == "act:r_pending_page" for _, _, action in server.requests) >= 4


def test_a_partial_listing_never_proves_a_deletion(server, artifacts):
    from jurisync.core.errors import PortalError

    server.pending_page_size = 2
    drafts = drafts_of_the_author(server, 4)
    adapter = adapter_for(server, artifacts)
    original = server.take_fault
    calls = {"removed": False}

    def after_remove(action):
        if action.startswith("act:w_remove"):
            calls["removed"] = True
        if calls["removed"] and action == "act:r_pending_page":
            return "drop_before"  # after the Remover, the second page never comes
        return original(action)

    server.take_fault = after_remove
    with pytest.raises(PortalError):
        adapter.delete(drafts[0].id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [drafts[0].id]  # it happened, but the adapter could not prove it


@pytest.mark.parametrize("break_row", ["wrong_id", "author_in_the_other_pole"])
def test_a_delete_is_refused_without_the_exact_id_and_the_author_in_the_active_pole(server, artifacts, break_row):
    from jurisync.core.filing import FilingRejected

    [draft] = drafts_of_the_author(server, 1)

    def broken(listed, row):
        if listed.id != draft.id:
            return row
        if break_row == "wrong_id":
            return row.replace(f">{draft.id}</a>", f">{draft.id}0</a>")
        return row.replace(f"{AUTHOR} X {INSS[0]}", f"{INSS[0]} X {AUTHOR}")

    server.pending_row_override = broken
    with pytest.raises(FilingRejected):
        adapter_for(server, artifacts).delete(draft.id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [] and server.writes() == []


def test_the_runner_deletes_the_prepared_draft_under_the_guards(server, artifacts, store):
    spec, remote = ready_draft(server, artifacts, store)
    runner = runner_for(store, adapter_for(server, artifacts))
    [job] = list(store._read("select id from filing_jobs"))  # the test's only job
    status = runner.delete(spec.tenant, job["id"])
    assert status.state == "deleted" and server.removed == [remote]
    runner.shutdown()


# -- documents -----------------------------------------------------------------------------------------------------


def test_names_that_collide_once_normalized_are_refused_before_any_request(server, artifacts, store):
    names = ("Petição inicial.pdf", "Laudo médico.pdf", "LAUDO  MEDICO.pdf")
    spec = make_spec(artifacts, names=names)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert (status.state, status.issue.code, status.next_action.action) == (
        "preparing_failed",
        "invalid_input",
        "fix_input",
    )
    assert server.created == 0 and server.requests == []
    runner.shutdown()


def test_the_same_file_name_with_other_bytes_is_not_the_manifest_item(artifacts):
    from jurisync.connectors.pje.filing.manifest import DocumentManifest, ListedDocument, Listing
    from jurisync.connectors.pje.filing.names import tagged_name
    from jurisync.connectors.pje.filing.plan import from_spec

    spec = make_spec(artifacts)
    plan = from_spec(spec)
    manifest = DocumentManifest.build(plan.documents, lambda ref: StoredArtifacts(artifacts).resolve(TENANT, ref))
    listed = [ListedDocument(item.upload_name, item.doc_type, item.description) for item in manifest.items]
    other = tagged_name(FILE_NAMES[1], "f" * 64)  # same file name, other bytes
    match = manifest.match(
        Listing((listed[0], ListedDocument(other, "Documento Comprobatório", "Anexo 1"), listed[2]), True)
    )
    assert match.states == {1: "verified", 2: "missing", 3: "verified"}
    assert match.extras == (1,) and match.needs_review and not match.verified
    reordered = manifest.match(Listing((listed[0], listed[2], listed[1]), True))
    assert reordered.of("verified") == [1, 2, 3] and not reordered.ordered and reordered.needs_review
    partial = manifest.match(Listing(tuple(listed), False))
    assert not partial.verified and not partial.needs_review


def test_an_extra_pdf_on_the_draft_needs_review_and_is_never_verified(server, artifacts, store, caplog):
    spec, remote = ready_draft(server, artifacts, store)
    server.drafts[remote].documents.append(
        {"name": "Outro arquivo.pdf", "type": "Outros Documentos", "description": "x", "content": b"%PDF-1"}
    )
    adapter = adapter_for(server, artifacts)
    plan = adapter.plan(spec)
    from jurisync.core.filing import FilingNeedsHuman

    context = Context(remote, {})
    with pytest.raises(FilingNeedsHuman):
        adapter.run(plan, context, only=frozenset({"documents"}), force=True)
    assert "documents" not in context.done
    assert ("documents", "mismatch", None, "failed") in context.events
    with adapter.transport() as transport:
        transport.bind(remote)
        draft = transport.draft_ref(f"{transport.update_url}?idProcesso={remote}", remote)
        writes = len(server.writes())
        found = adapter.inspect(plan, transport, draft, adapter.manifest(plan))
    assert found.documents == "needs_review" and found.status == "needs_review"
    assert len(server.writes()) == writes  # the inspection wrote nothing
    assert_no_personal_data(caplog, context.events)


def test_the_order_holds_after_a_resume(server, artifacts, store):
    server.refuse_bytes = {"Laudo"}  # doc-02's bytes are refused every time in the first run
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    failed = run_to_end(runner, spec)
    assert failed.state == "preparing_failed"
    draft = server.drafts[failed.remote_draft_id]
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial"]  # doc-03 waited behind doc-02
    server.refuse_bytes = set()
    status = resume(runner, spec, failed.job_id)
    assert status.state == "ready", status.issue
    assert [doc["description"] for doc in draft.documents] == ["Petição inicial", "Anexo 1", "Anexo 2"]
    runner.shutdown()


def test_a_lost_answer_after_gravar_does_not_upload_the_row_twice(server, artifacts, store):
    server.fault("act:w_row_save", "lose_after")
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "ready", status.issue
    assert len(server.drafts[status.remote_draft_id].documents) == 3
    runner.shutdown()


def test_a_paged_document_grid_is_inconclusive_never_verified(server, artifacts, store):
    server.document_page_size = 2
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, make_spec(artifacts))
    assert status.state == "preparing_failed" and status.issue.code == "portal_unavailable"
    assert "documents" not in status.progress.completed_phases
    runner.shutdown()


# -- capabilities and other portals --------------------------------------------------------------------------------


def test_the_adapter_only_prepares_drafts(server, artifacts):
    from jurisync.core.errors import NotSupported
    from jurisync.core.filing import FilingService, RemoteDraftDeleter

    adapter = adapter_for(server, artifacts)
    assert adapter.capabilities.modes == ("draft_only",)
    assert adapter.capabilities.kinds == ("inicial",) and adapter.capabilities.supports_draft_delete
    assert isinstance(adapter, RemoteDraftDeleter)
    assert not hasattr(adapter, "submit") and not hasattr(adapter, "check_receipt")
    with pytest.raises(NotSupported):
        FilingService._require_submit(adapter)  # pyright: ignore[reportArgumentType] - confirm and submit both call it


def test_another_portal_with_another_root_runs_the_same_flow(artifacts, store):
    other = replace(TRF5, key="trf9-1g", tribunal="TRF9", host="pje.trf9.example.invalid", root="/pje1g/")
    server = make_server(other)
    adapter = adapter_for(server, artifacts, other)
    runner = runner_for(store, adapter, key="trf9-1g")
    status = run_to_end(runner, make_spec(artifacts, portal="trf9-1g"))
    assert status.state == "ready", status.issue
    assert server.urls and all(url.startswith("https://pje.trf9.example.invalid/pje1g/") for url in server.urls)
    adapter.delete(status.remote_draft_id, name=AUTHOR, cpf=AUTHOR_CPF)
    assert server.removed == [status.remote_draft_id]
    runner.shutdown()
