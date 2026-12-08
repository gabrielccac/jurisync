"""Durable background filing preparation: strict initial-filing models, the local job store and the runner.

Every party, CPF, CNPJ and process here is fictitious (synthetic CPF, CNJ with check digits 00).
"""

import logging
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from pydantic import TypeAdapter, ValidationError

from jurisync.core.errors import InputError, NotSupported, PortalUnavailable
from jurisync.core.filing import (
    ArtifactRef,
    FilingAddress,
    FilingAttachment,
    FilingAttributes,
    FilingBusy,
    FilingCapabilities,
    FilingDocument,
    FilingDraft,
    FilingIssue,
    FilingNeedsHuman,
    FilingParty,
    FilingRepresentative,
    FilingRunner,
    FilingStatusSnapshot,
    InitialFilingDraft,
    LeaseLost,
    LocalFilingStore,
    PreparationContext,
    next_action,
)

PARTY_NAMES = ("Fulana Fictícia de Teste", "Empresa Imaginária Ltda", "Município de Lugar Nenhum", "Beltrano Inventado")
CPF = "111.444.777-35"
CNPJ = "11.222.333/0001-81"
DESCRIPTION = "Petição inicial de Fulana Fictícia"
OWNER = "runner:test"


def document(index, role="supporting", **changes):
    artifact = ArtifactRef(artifact_id=f"art-{index}", sha256=f"{index:x}" * 64, size_bytes=1000 + index, pages=index)
    values = {"role": role, "doc_type": "Documento", "description": f"Anexo {index}", "artifact": artifact}
    return FilingDocument(**{**values, **changes})


@pytest.fixture
def spec():
    lawyer = FilingRepresentative(name=PARTY_NAMES[3], cpf="529.982.247-25", oab_number="12345", oab_state="PE")
    return InitialFilingDraft(
        tenant="office-a",
        user="lawyer-1",
        portal="portal-a",
        court="court-a",
        parties=(
            FilingParty(
                pole="active",
                role="Autor",
                person_type="PF",
                name=PARTY_NAMES[0],
                tax_id=CPF,
                address=FilingAddress(cep="50000-000", numero="10"),
                representatives=(lawyer,),
            ),
            FilingParty(pole="passive", role="Réu", person_type="PJ", name=PARTY_NAMES[1], tax_id=CNPJ),
            FilingParty(
                pole="passive", role="Réu", person_type="public_body", name=PARTY_NAMES[2], tax_id="00.000.000/0001-00"
            ),
        ),
        attributes=FilingAttributes(claim_value_cents=1_000_00, legal_aid=True, priorities=("idoso",)),
        documents=(
            document(1, "main", description=DESCRIPTION),
            document(2, volume="1"),
            document(3),
        ),
        routing={"classe": "7", "assuntos": ["10", "11"], "competencia": {"id": 3, "nome": "Cível"}},
    )


@pytest.fixture
def store(tmp_path):
    with LocalFilingStore(tmp_path / "filing.sqlite") as store:
        yield store


class Portal:
    """The remote side: drafts created, documents attached."""

    def __init__(self):
        self.drafts = {}
        self.created = 0
        self.deleted = []

    def create(self):
        self.created += 1
        draft_id = str(9000 + self.created)
        self.drafts[draft_id] = []
        return draft_id


class Adapter:
    PHASES = ("create_draft", "fill_parties", "upload_documents", "verify")

    def __init__(self, portal, *, modes=("submit",)):
        self.portal = portal
        self.capabilities = FilingCapabilities(
            filing_types=("peticao",), kinds=("intermediaria", "inicial"), modes=modes, supports_draft_delete=True
        )
        self.fail_at_document = None
        self.error = PortalUnavailable("portal fora")
        self.conflict = False
        self.calls = []
        self.block = None

    def phases(self, spec):
        return self.PHASES

    def prepare(self, spec, context: PreparationContext):
        if context.remote_draft_id is None:
            context.emit_event("create_draft", "creating")
            context.reserve_remote_creation()
            context.bind_remote_draft(self.portal.create())
            context.record_phase_done("create_draft", context.remote_draft_id)
        if context.completed("fill_parties") is None:
            self.calls.append("fill_parties")
            for index, party in enumerate(spec.parties, 1):
                context.emit_event("fill_parties", "party_added", item_ref=f"party-{party.pole}-{index:02d}")
            context.record_phase_done("fill_parties", f"parties-{len(spec.parties)}")
        if context.completed("upload_documents") is None:
            attached = self.portal.drafts[context.remote_draft_id]
            for index, item in enumerate(spec.documents, 1):
                if self.block is not None:
                    self.block.wait(5)
                    context.heartbeat()
                if item.artifact.sha256 in attached:
                    context.emit_event(
                        "upload_documents", "already_attached", item_ref=f"doc-{index:02d}", status="skipped"
                    )
                    continue
                if self.fail_at_document == index:
                    raise self.error
                attached.append(item.artifact.sha256)
                self.calls.append(f"upload-{index}")
                context.emit_event("upload_documents", "document_attached", item_ref=f"doc-{index:02d}", duration_ms=5)
                context.update_items("documents", done=index, total=len(spec.documents))
            context.record_phase_done("upload_documents", f"docs-{len(spec.documents)}")
        if self.conflict:
            raise FilingNeedsHuman("O tipo de Fulana Fictícia diverge no portal")
        context.record_phase_done("verify", spec.draft_hash[:16])

    def delete_remote_draft(self, spec, remote_draft_id):
        self.portal.deleted.append(remote_draft_id)
        self.portal.drafts.pop(remote_draft_id)


@pytest.fixture
def portal():
    return Portal()


@pytest.fixture
def runner(store, portal):
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    yield runner
    assert runner.shutdown(timeout=5)


def adapter_of(runner) -> Adapter:
    return runner._adapters["portal-a"]


def run(runner, spec, key="key-1"):
    snapshot = runner.enqueue(spec, idempotency_key=key)
    assert runner.wait(snapshot.job_id, timeout=5)
    return runner.status(spec.tenant, snapshot.job_id, event_limit=100)


# Models


def test_initial_draft_is_strict_and_needs_one_main_document_and_distinct_artifacts(spec):
    assert spec.kind == "inicial"
    assert FilingDraft.kind == "intermediaria"
    assert InitialFilingDraft.model_validate_json(spec.model_dump_json()) == spec
    data = dict(spec)
    assert InitialFilingDraft.model_validate(data) == spec
    with pytest.raises(ValidationError):
        InitialFilingDraft.model_validate({**data, "unexpected": 1})
    with pytest.raises(ValidationError):
        InitialFilingDraft.model_validate({**data, "parties": ()})
    with pytest.raises(ValidationError):
        InitialFilingDraft.model_validate({**data, "documents": ()})
    with pytest.raises(ValidationError, match="exactly one main"):
        spec.model_validate({**data, "documents": (document(2), document(3))})
    with pytest.raises(ValidationError, match="exactly one main"):
        spec.model_validate({**data, "documents": (document(1, "main"), document(2, "main"))})
    duplicate = document(2).model_copy(update={"artifact": document(1).artifact})
    with pytest.raises(ValidationError, match="own artifact"):
        spec.model_validate({**data, "documents": (document(1, "main"), duplicate)})
    with pytest.raises(ValidationError):
        spec.model_validate({**data, "routing": {"valor": float("nan")}})
    with pytest.raises(ValidationError):
        ArtifactRef(artifact_id="a", sha256="a" * 64, size_bytes="10", pages=1)
    with pytest.raises(ValidationError):
        FilingParty(pole="active", role="Autor", person_type="PX", name="P1", tax_id=CPF)
    with pytest.raises(ValidationError):
        FilingAttributes(claim_value_cents=-1)
    with pytest.raises(ValidationError) as error:
        FilingParty(pole="active", role="Autor", person_type="PF", name=" ", tax_id=CPF)
    assert CPF not in str(error.value)
    assert {party.person_type for party in spec.parties} == {"PF", "PJ", "public_body"}


def test_capabilities_default_to_the_existing_intermediate_submit_flow():
    caps = FilingCapabilities(filing_types=("juntada",))
    assert (caps.kinds, caps.modes, caps.supports_draft_delete) == (("intermediaria",), ("submit",), False)
    with pytest.raises(ValidationError):
        FilingCapabilities(filing_types=("juntada",), modes=("auto",))


def test_draft_hash_seals_every_content_field_and_order(spec):
    base = spec.draft_hash
    parties, documents = spec.parties, spec.documents
    changes = [
        {"court": "court-b"},
        {"portal": "portal-b"},
        {"routing": {**spec.routing, "classe": "8"}},
        {"routing": {**spec.routing, "assuntos": ["11", "10"]}},
        {"routing": {**spec.routing, "competencia": {"id": 4, "nome": "Cível"}}},
        {"parties": (parties[1], parties[0], parties[2])},
        {"parties": (parties[0].model_copy(update={"name": "Outra Pessoa Fictícia"}), *parties[1:])},
        {"parties": (parties[0].model_copy(update={"representatives": ()}), *parties[1:])},
        {"attributes": spec.attributes.model_copy(update={"injunction": True})},
        {"attributes": spec.attributes.model_copy(update={"secrecy_level": 1})},
        {"documents": (documents[0], documents[2], documents[1])},
        {"documents": (documents[0].model_copy(update={"description": "Outra"}), *documents[1:])},
        {"documents": (documents[0], documents[1].model_copy(update={"volume": "2"}), documents[2])},
        {"documents": (documents[0], documents[1].model_copy(update={"doc_type": "Procuração"}), documents[2])},
    ]
    hashes = {spec.model_copy(update=change).draft_hash for change in changes}
    assert base not in hashes
    assert len(hashes) == len(changes)
    renamed = documents[1].model_copy(
        update={"artifact": documents[1].artifact.model_copy(update={"artifact_id": "x"})}
    )
    same = [
        {"tenant": "office-b", "user": "lawyer-2"},
        {"routing": dict(reversed(spec.routing.items()))},
        {"documents": (documents[0], renamed, documents[2])},
    ]
    assert {spec.model_copy(update=change).draft_hash for change in same} == {base}


# Store


def test_jobs_are_idempotent_per_key_and_refuse_other_content(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    assert (job.state, job.kind, job.draft_hash, job.remote_draft_id) == ("queued", "inicial", spec.draft_hash, None)
    assert store.create_or_get_job(spec, idempotency_key="key-1").id == job.id
    assert store.spec("office-a", job.id) == spec
    for other in (
        spec.model_copy(update={"court": "court-b"}),
        spec.model_copy(update={"user": "lawyer-2"}),
        spec.model_copy(update={"portal": "portal-b"}),
    ):
        with pytest.raises(InputError, match="idempotência"):
            store.create_or_get_job(other, idempotency_key="key-1")
    intermediate = FilingDraft(
        tenant="office-a",
        user="lawyer-1",
        portal="portal-a",
        court="court-a",
        process_number="0000001-00.2026.8.17.0001",
        filing_type="peticao",
        attachments=(FilingAttachment(artifact_id="P1", sha256="a" * 64, pages=1),),
    )
    other = store.create_or_get_job(intermediate, idempotency_key="key-2")
    assert other.kind == "intermediaria"
    assert store.spec("office-a", other.id) == intermediate
    assert store.create_or_get_job(spec.model_copy(update={"tenant": "office-b"}), idempotency_key="key-1").id != job.id
    assert store.job("office-b", job.id) is None


def test_creation_is_reserved_before_the_portal_call_and_bound_right_after(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    with pytest.raises(LeaseLost):
        store.reserve_remote_creation("office-a", job.id, OWNER)
    store.start_preparation("office-a", job.id, OWNER, 30, phases=Adapter.PHASES)
    with pytest.raises(FilingBusy):
        store.acquire_lease("office-a", job.id, "runner:other", 30)
    with pytest.raises(FilingBusy):
        store.start_preparation("office-a", job.id, "runner:other", 30)
    assert store.reserve_remote_creation("office-a", job.id, OWNER).state == "creating_remote"
    with pytest.raises(InputError):
        store.reserve_remote_creation("office-a", job.id, OWNER)
    with pytest.raises(LeaseLost):
        store.bind_remote_draft("office-a", job.id, "runner:other", "9001")
    with pytest.raises(InputError):
        store.bind_remote_draft("office-a", job.id, OWNER, "../9001?x=1")
    bound = store.bind_remote_draft("office-a", job.id, OWNER, "9001")
    assert (bound.state, bound.remote_draft_id) == ("preparing", "9001")
    assert store.remote_lock_holder("office-a", "portal-a", "9001") == f"job:{job.id}"
    with pytest.raises(LeaseLost):
        store.renew_lease("office-a", job.id, "runner:other", 30)
    assert [row["event"] for row in store.audit("office-a", job.id)] == [
        "queued",
        "preparation_started",
        "creating_remote",
        "remote_bound",
    ]
    # Another job can never bind the same remote draft while this one is active.
    other = store.create_or_get_job(spec.model_copy(update={"court": "court-b"}), idempotency_key="key-2")
    store.start_preparation("office-a", other.id, "runner:other", 30)
    store.reserve_remote_creation("office-a", other.id, "runner:other")
    with pytest.raises((FilingNeedsHuman, FilingBusy)):
        store.bind_remote_draft("office-a", other.id, "runner:other", "9001")


def test_preparation_and_deletion_exclude_each_other_on_the_remote_draft(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    store.start_preparation("office-a", job.id, OWNER, 30)
    store.reserve_remote_creation("office-a", job.id, OWNER)
    store.bind_remote_draft("office-a", job.id, OWNER, "9001")
    with pytest.raises(FilingBusy):
        store.begin_delete("office-a", job.id, "deleter:1", 30)
    with pytest.raises(FilingBusy):
        store.acquire_remote_lock("office-a", "portal-a", "9001", "delete:deleter", 30)
    store.mark_preparing_failed(
        "office-a", job.id, OWNER, FilingIssue(code="portal_unavailable", retryable=True, owner="agent", next_step="x")
    )
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    store.begin_delete("office-a", job.id, "deleter:1", 30)
    with pytest.raises(FilingBusy):
        store.start_preparation("office-a", job.id, OWNER, 30)
    with pytest.raises(LeaseLost):
        store.mark_deleted("office-a", job.id, "deleter:2")
    deleted = store.mark_deleted("office-a", job.id, "deleter:1")
    assert deleted.state == "deleted"
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    with pytest.raises(InputError):
        store.start_preparation("office-a", job.id, OWNER, 30)


def test_audit_is_append_only_and_snapshots_are_immutable(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    with closing(sqlite3.connect(store.path, autocommit=True)) as connection:
        for sql in (
            "update filing_audit set detail = 'P2'",
            "delete from filing_audit",
            "insert or replace into filing_audit select id, job_id, event, actor, at, 'P2' from filing_audit",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(sql)
        for sql in ("update filing_snapshots set payload_json = '{}'", "delete from filing_snapshots"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                connection.execute(sql)
    assert len(store.audit("office-a", job.id)) == 1


def test_events_page_by_sequence_and_refuse_anything_but_opaque_references(store, spec):
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    for index in range(1, 6):
        store.append_event("office-a", job.id, phase="upload_documents", code="attached", item_ref=f"doc-{index:02d}")
    events = store.events("office-a", job.id, since_seq=2, limit=2)
    assert [event.seq for event in events] == [3, 4]
    assert [event.item_ref for event in events] == ["doc-02", "doc-03"]
    assert store.events("office-a", job.id, since_seq=6) == []
    assert len(store.events("office-a", job.id, limit=10_000)) == 6
    assert store.events("office-b", job.id) == []
    for bad in (
        {"item_ref": PARTY_NAMES[0]},
        {"item_ref": "111.444.777-35"},
        {"item_ref": "peticao.pdf"},
        {"code": "Falha de Fulana"},
        {"error_code": "https://portal.example/x"},
    ):
        with pytest.raises(InputError, match="opacas"):
            store.append_event("office-a", job.id, **{"phase": "upload_documents", "code": "attached", **bad})
    assert len(store.events("office-a", job.id, limit=100)) == 6


def test_expired_leases_settle_each_in_flight_state(store, spec):
    now = 1_000.0
    jobs = {}
    for name in ("creating", "preparing", "sending", "queued"):
        jobs[name] = store.create_or_get_job(spec.model_copy(update={"court": name}), idempotency_key=name).id
        store.start_preparation("office-a", jobs[name], OWNER, 30, clock=lambda: now)
    store.reserve_remote_creation("office-a", jobs["creating"], OWNER, clock=lambda: now)
    for name, remote in (("preparing", "9001"), ("sending", "9002")):
        store.reserve_remote_creation("office-a", jobs[name], OWNER, clock=lambda: now)
        store.bind_remote_draft("office-a", jobs[name], OWNER, remote, clock=lambda: now)
    store.mark_ready("office-a", jobs["sending"], OWNER, clock=lambda: now)
    store.mark_confirmed("office-a", jobs["sending"], "reviewer:1", clock=lambda: now)
    store.begin_sending("office-a", jobs["sending"], OWNER, 30, clock=lambda: now)

    assert store.recover_expired_leases(clock=lambda: now + 29) == []
    recovered = store.recover_expired_leases(clock=lambda: now + 31)
    assert {job_id: state for _, job_id, state in recovered} == {
        jobs["creating"]: "creation_ambiguous",
        jobs["preparing"]: "preparing_failed",
        jobs["sending"]: "ambiguous",
        jobs["queued"]: "preparing_failed",
    }
    assert store.recover_expired_leases(clock=lambda: now + 100) == []
    preparing = store.require_job("office-a", jobs["preparing"])
    assert (preparing.lease_owner, preparing.remote_draft_id) == (None, "9001")
    assert preparing.issue is not None and preparing.issue.retryable
    assert store.remote_lock_holder("office-a", "portal-a", "9001") is None
    with pytest.raises(LeaseLost):
        store.finish_sending("office-a", jobs["sending"], OWNER, "submitted", receipt_ref="a" * 32)
    ambiguous = store.audit("office-a", jobs["sending"])[-1]
    assert (ambiguous["event"], ambiguous["actor"], ambiguous["detail"]) == (
        "lease_expired",
        "recovery",
        "sending->ambiguous",
    )
    assert store.events("office-a", jobs["sending"], limit=100)[-1].error_code == "filing_ambiguous"


def test_creation_ambiguous_refuses_automatic_retry_until_reconciled(store, spec, portal):
    now = 1_000.0
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    store.start_preparation("office-a", job.id, OWNER, 30, clock=lambda: now)
    store.reserve_remote_creation("office-a", job.id, OWNER, clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 60)
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER)
    try:
        snapshot = runner.status("office-a", job.id)
        assert (snapshot.state, snapshot.next_action.action, snapshot.next_action.owner) == (
            "creation_ambiguous",
            "reconcile_portal",
            "user",
        )
        assert snapshot.issue is not None and snapshot.issue.code == "filing_creation_ambiguous"
        with pytest.raises(InputError) as refused:
            runner.start_or_resume("office-a", job.id)
        assert refused.value.code == "filing_creation_ambiguous"
        assert portal.created == 0
        with pytest.raises(InputError):
            store.resolve_creation_ambiguous("office-a", job.id, "reviewer:1", resolution="bound")
        bound = store.resolve_creation_ambiguous(
            "office-a", job.id, "reviewer:1", resolution="bound", remote_draft_id="7001"
        )
        assert (bound.state, bound.remote_draft_id) == ("preparing_failed", "7001")
        assert runner.status("office-a", job.id).next_action.action == "resume"
        portal.drafts["7001"] = []
        runner.start_or_resume("office-a", job.id)
        assert runner.wait(job.id, timeout=5)
        assert runner.status("office-a", job.id).state == "ready"
        assert portal.created == 0
        assert portal.drafts["7001"] == [item.artifact.sha256 for item in spec.documents]
    finally:
        assert runner.shutdown(timeout=5)


def test_creation_ambiguous_can_be_discarded_and_queued_again(store, spec):
    now = 1_000.0
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    store.start_preparation("office-a", job.id, OWNER, 30, clock=lambda: now)
    store.reserve_remote_creation("office-a", job.id, OWNER, clock=lambda: now)
    store.recover_expired_leases(clock=lambda: now + 60)
    with pytest.raises(InputError):
        store.resolve_creation_ambiguous("office-a", job.id, "reviewer:1", resolution="discarded", remote_draft_id="1")
    queued = store.resolve_creation_ambiguous("office-a", job.id, "reviewer:1", resolution="discarded")
    assert (queued.state, queued.remote_draft_id, queued.issue) == ("queued", None, None)
    assert store.audit("office-a", job.id)[-1]["event"] == "creation_discarded"


# Runner


def test_runner_prepares_in_the_background_and_asks_for_review(runner, spec, portal, store):
    snapshot = run(runner, spec)
    TypeAdapter(FilingStatusSnapshot).validate_python(snapshot)
    assert (snapshot.state, snapshot.kind, snapshot.remote_draft_id) == ("ready", "inicial", "9001")
    assert snapshot.next_action.action == "review_and_approve"
    assert snapshot.progress.completed_phases == Adapter.PHASES
    assert snapshot.progress.remaining_phases == ()
    assert snapshot.progress.items["documents"].done == snapshot.progress.items["documents"].total == 3
    assert snapshot.issue is None
    refs = [event.item_ref for event in snapshot.events if event.item_ref]
    assert refs == ["party-active-01", "party-passive-02", "party-passive-03", "doc-01", "doc-02", "doc-03"]
    assert [event.seq for event in snapshot.events] == list(range(1, len(snapshot.events) + 1))
    assert runner.status(spec.tenant, snapshot.job_id, since_seq=snapshot.next_since_seq).events == ()
    assert portal.created == 1
    job = store.require_job(spec.tenant, snapshot.job_id)
    assert (job.lease_owner, job.lease_until) == (None, None)
    # Enqueueing the same key again returns the job without preparing it again.
    assert runner.enqueue(spec, idempotency_key="key-1").job_id == snapshot.job_id
    assert portal.created == 1


def test_a_failed_run_resumes_from_its_completed_phases_without_a_new_draft(runner, spec, portal):
    adapter = adapter_of(runner)
    adapter.fail_at_document = 2
    snapshot = run(runner, spec)
    assert snapshot.state == "preparing_failed"
    assert snapshot.issue is not None
    assert (snapshot.issue.code, snapshot.issue.retryable) == ("portal_unavailable", True)
    assert snapshot.next_action.action == "resume"
    assert snapshot.progress.completed_phases == ("create_draft", "fill_parties")
    assert "upload_documents" in snapshot.progress.remaining_phases

    adapter.fail_at_document = None
    runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert runner.wait(snapshot.job_id, timeout=5)
    resumed = runner.status(spec.tenant, snapshot.job_id, event_limit=100)
    assert resumed.state == "ready"
    assert portal.created == 1
    assert adapter.calls == ["fill_parties", "upload-1", "upload-2", "upload-3"]
    assert [event.code for event in resumed.events if event.item_ref == "doc-01"] == [
        "document_attached",
        "already_attached",
    ]
    assert any(event.code == "resumed" for event in resumed.events)


def test_a_crashed_preparation_is_recovered_and_resumed_without_recreating_the_draft(store, spec, portal):
    now = time.time()
    job = store.create_or_get_job(spec, idempotency_key="key-1")
    store.start_preparation("office-a", job.id, "runner:dead", 1, phases=Adapter.PHASES, clock=lambda: now - 10)
    store.reserve_remote_creation("office-a", job.id, "runner:dead")
    store.bind_remote_draft("office-a", job.id, "runner:dead", portal.create())
    store.record_phase("office-a", job.id, "runner:dead", "create_draft", "9001")
    runner = FilingRunner(store, {"portal-a": Adapter(portal)}, owner=OWNER)
    try:
        assert runner.recover() == [("office-a", job.id, "preparing_failed")]
        runner.start_or_resume("office-a", job.id)
        assert runner.wait(job.id, timeout=5)
        assert runner.status("office-a", job.id).state == "ready"
        assert portal.created == 1
    finally:
        assert runner.shutdown(timeout=5)


def test_a_draft_only_portal_hands_the_ready_draft_to_the_lawyer(store, spec, portal):
    runner = FilingRunner(store, {"portal-a": Adapter(portal, modes=("draft_only",))}, owner=OWNER)
    try:
        snapshot = run(runner, spec)
        assert (snapshot.state, snapshot.next_action.action, snapshot.next_action.owner) == (
            "ready",
            "manual_protocol_in_portal",
            "user",
        )
    finally:
        assert runner.shutdown(timeout=5)


def test_a_portal_conflict_needs_a_human_and_is_not_retried(runner, spec, store):
    adapter = adapter_of(runner)
    adapter.conflict = True
    snapshot = run(runner, spec)
    assert (snapshot.state, snapshot.next_action.action) == ("needs_human", "manual_portal_fix")
    assert snapshot.issue is not None and snapshot.issue.code == "filing_needs_human"
    with pytest.raises(FilingNeedsHuman):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    adapter.conflict = False
    store.resolve_needs_human(spec.tenant, snapshot.job_id, "reviewer:1")
    runner.start_or_resume(spec.tenant, snapshot.job_id)
    assert runner.wait(snapshot.job_id, timeout=5)
    assert runner.status(spec.tenant, snapshot.job_id).state == "ready"


def test_unknown_portal_and_kind_are_refused_before_any_job(store, spec, portal):
    adapter = Adapter(portal)
    adapter.capabilities = FilingCapabilities(filing_types=("peticao",))
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER)
    try:
        with pytest.raises(NotSupported):
            runner.enqueue(spec, idempotency_key="key-1")
        with pytest.raises(NotSupported):
            runner.enqueue(spec.model_copy(update={"portal": "portal-z"}), idempotency_key="key-1")
        assert store._read("select id from filing_jobs") == []
    finally:
        assert runner.shutdown(timeout=5)


def test_no_personal_data_reaches_events_issues_logs_or_job_rows(runner, spec, store, caplog):
    adapter = adapter_of(runner)
    adapter.fail_at_document = 3
    adapter.error = RuntimeError(f"{PARTY_NAMES[0]} {CPF} https://portal.example/doc/peticao.pdf")
    caplog.set_level(logging.DEBUG)
    snapshot = run(runner, spec)
    assert snapshot.issue is not None
    assert (snapshot.issue.code, snapshot.issue.owner) == ("unexpected", "support")
    stored = [
        str(tuple(row))
        for table in ("filing_jobs", "filing_events", "filing_audit", "remote_draft_locks")
        for row in store._read(f"select * from {table}")
    ]
    texts = [snapshot.model_dump_json(), *stored, *(record.getMessage() for record in caplog.records)]
    secrets = (*PARTY_NAMES, CPF, CNPJ, "529.982.247-25", DESCRIPTION, "peticao.pdf", "portal.example", "lawyer-1")
    leaked = [(secret, text) for text in texts for secret in secrets if secret in text]
    assert leaked == []


def test_shutdown_interrupts_a_run_cleanly_and_the_job_stays_resumable(store, spec, portal):
    adapter = Adapter(portal)
    adapter.block = threading.Event()
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=30, heartbeat_seconds=0.05)
    snapshot = runner.enqueue(spec, idempotency_key="key-1")
    deadline = time.monotonic() + 5
    while runner.status(spec.tenant, snapshot.job_id).state != "preparing" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert runner.status(spec.tenant, snapshot.job_id).next_action.action == "wait"
    stopping = threading.Thread(target=runner.shutdown, kwargs={"timeout": 5})
    stopping.start()
    adapter.block.set()
    stopping.join(5)
    assert runner.shutdown(timeout=5)
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("filing-")]
    job = store.require_job(spec.tenant, snapshot.job_id)
    assert (job.state, job.lease_owner) == ("preparing_failed", None)
    assert job.issue is not None and job.issue.code == "filing_interrupted"
    with pytest.raises(FilingBusy):
        runner.start_or_resume(spec.tenant, snapshot.job_id)
    adapter.block = None
    successor = FilingRunner(store, {"portal-a": adapter}, owner="runner:next")
    try:
        successor.start_or_resume(spec.tenant, snapshot.job_id)
        assert successor.wait(snapshot.job_id, timeout=5)
        assert successor.status(spec.tenant, snapshot.job_id).state == "ready"
        assert portal.created == 1
    finally:
        assert successor.shutdown(timeout=5)


def test_the_heartbeat_keeps_a_long_run_alive(store, spec, portal):
    adapter = Adapter(portal)
    adapter.block = threading.Event()
    runner = FilingRunner(store, {"portal-a": adapter}, owner=OWNER, lease_seconds=0.5, heartbeat_seconds=0.05)
    try:
        snapshot = runner.enqueue(spec, idempotency_key="key-1")
        for _ in range(12):  # more than twice the lease
            time.sleep(0.1)
            assert runner.status(spec.tenant, snapshot.job_id).state in ("queued", "creating_remote", "preparing")
        adapter.block.set()
        assert runner.wait(snapshot.job_id, timeout=5)
        assert runner.status(spec.tenant, snapshot.job_id).state == "ready"
    finally:
        assert runner.shutdown(timeout=5)


def test_delete_needs_the_capability_and_removes_the_remote_draft(runner, spec, portal):
    snapshot = run(runner, spec)
    deleted = runner.delete(spec.tenant, snapshot.job_id)
    assert (deleted.state, deleted.next_action.action) == ("deleted", "done")
    assert portal.deleted == ["9001"]
    with pytest.raises(InputError):
        runner.delete(spec.tenant, snapshot.job_id)


@pytest.mark.parametrize(
    ("state", "modes", "running", "expected"),
    [
        ("queued", ("submit",), True, "wait"),
        ("queued", ("submit",), False, "resume"),
        ("preparing", ("submit",), True, "wait"),
        ("ready", ("submit", "draft_only"), False, "review_and_approve"),
        ("ready", ("draft_only",), False, "manual_protocol_in_portal"),
        ("ambiguous", ("submit",), False, "reconcile_portal"),
        ("creation_ambiguous", ("submit",), False, "reconcile_portal"),
        ("needs_human", ("submit",), False, "manual_portal_fix"),
        ("preparing_failed", ("submit",), False, "resume"),
        ("failed", ("submit",), False, "fix_input"),
        ("submitted", ("submit",), False, "done"),
    ],
)
def test_next_action_follows_state_and_modes(state, modes, running, expected):
    action = next_action(state, modes, None, running=running)
    assert action.action == expected
    assert (action.poll_after_seconds is not None) == (expected == "wait")
    bad_input = FilingIssue(code="invalid_input", retryable=False, owner="agent", next_step="corrija")
    assert next_action("preparing_failed", ("submit",), bad_input, running=False).action == "fix_input"
